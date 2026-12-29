-- Database for the Telegram version of Star Cineplex Alert.
-- Run once in a new Supabase project (SQL Editor), then run schedule.sql.
--
-- Everything sits in the "private" schema, which Supabase's web API can't reach. The bot on
-- Vercel uses only the bot_* functions below, and only with the project's secret key.

create schema if not exists private;
revoke all on schema private from public;

-- One row: what the last check saw, and how the bot is doing.
create table private.state (
  id boolean primary key default true check (id),
  rev bigint not null default 0,             -- goes up whenever someone changes their settings
  sig text not null default '',              -- fingerprint of the last schedule that was dealt with
  seen jsonb not null default '{}',
  snapshot jsonb,
  halls jsonb not null default '{}',
  checked timestamptz,
  failures int not null default 0,
  owner bigint,                              -- first person to tap Start; told if checks keep failing
  username text not null default '',
  setup text not null default '',
  url text not null default '',              -- the bot's https address on Vercel
  tick_token text not null default replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', ''),
  lease timestamptz not null default '-infinity'
);
insert into private.state default values;

create table private.people (
  chat bigint primary key,
  active boolean not null default true,
  settings jsonb not null,
  progress jsonb not null,
  version bigint not null default 1
);
create table private.outbox (
  id bigint generated always as identity primary key,
  chat bigint not null,
  html text not null,
  made timestamptz not null default now()
);
create index outbox_chat on private.outbox (chat);
create table private.history (
  id bigint generated always as identity primary key,
  chat bigint not null,
  at timestamptz not null default now(),
  title text not null, body text not null, url text not null
);
create index history_chat on private.history (chat, id);

alter table private.state enable row level security;
alter table private.people enable row level security;
alter table private.outbox enable row level security;
alter table private.history enable row level security;

-- ------------------------------------------------------------------ the check, once a minute

-- Start a check. Null if the token is wrong or another check is still going.
create function public.bot_begin(token text) returns jsonb
language sql security definer set search_path = '' as $$
  update private.state set lease = now() + interval '75 seconds'
  where tick_token = token and token <> '' and lease < now()
  returning jsonb_build_object('sig', sig, 'failures', failures, 'owner', owner, 'setup', setup, 'url', url, 'halls', halls);
$$;

create function public.bot_people() returns jsonb
language sql security definer set search_path = '' as $$
  select jsonb_build_object('rev', s.rev, 'seen', s.seen, 'people', coalesce(
    (select jsonb_agg(jsonb_build_object('chat', p.chat, 'settings', p.settings, 'progress', p.progress)) from private.people p where p.active), '[]'))
  from private.state s;
$$;

-- Save a check's results all together. False, saving nothing, if someone changed their
-- settings since bot_people(): the bot then works it out again.
create function public.bot_commit(rev bigint, sig text, seen jsonb, snapshot jsonb, progress jsonb, mail jsonb, events jsonb) returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  update private.state s set sig = bot_commit.sig, seen = bot_commit.seen, snapshot = bot_commit.snapshot where s.rev = bot_commit.rev;
  if not found then return false; end if;
  update private.people p set progress = x.value from jsonb_each(bot_commit.progress) x where p.chat = x.key::bigint;
  insert into private.outbox (chat, html)
    select (m.value->>0)::bigint, m.value->>1 from jsonb_array_elements(mail) with ordinality m(value, n) order by n;
  insert into private.history (chat, title, body, url)
    select (e.value->>0)::bigint, e.value->>1, e.value->>2, e.value->>3 from jsonb_array_elements(events) with ordinality e(value, n) order by n;
  delete from private.history h using (
    select id, row_number() over (partition by chat order by id desc) as n from private.history) old
    where old.id = h.id and old.n > 30;
  return true;
end $$;

create function public.bot_mail(most int) returns jsonb
language sql security definer set search_path = '' as $$
  delete from private.outbox where made < now() - interval '12 hours';  -- too late to be any use
  select coalesce(jsonb_agg(jsonb_build_array(id, chat, html) order by id), '[]')
  from (select * from private.outbox order by id limit most) o;
$$;

create function public.bot_sent(ids bigint[]) returns void
language sql security definer set search_path = '' as $$
  delete from private.outbox where id = any(ids);
$$;

create function public.bot_post(chat bigint, html text) returns void
language sql security definer set search_path = '' as $$
  insert into private.outbox (chat, html) values (chat, html);
$$;

-- Note whether the schedule could be read, and return how many checks have failed in a row.
create function public.bot_checked(ok boolean) returns int
language sql security definer set search_path = '' as $$
  update private.state set checked = case when ok then now() else checked end, failures = case when ok then 0 else failures + 1 end
  where id returning failures;
$$;

create function public.bot_end() returns void
language sql security definer set search_path = '' as $$
  update private.state set lease = '-infinity' where id;
$$;

create function public.bot_note(username text default null, setup text default null, halls jsonb default null) returns void
language sql security definer set search_path = '' as $$
  update private.state s set username = coalesce(bot_note.username, s.username), setup = coalesce(bot_note.setup, s.setup), halls = coalesce(bot_note.halls, s.halls) where s.id;
$$;

-- ------------------------------------------------------------------ one person

-- Their settings and the site as of the last check. The schedule is left out if the caller already has it.
create function public.bot_person(who bigint, known_sig text) returns jsonb
language sql security definer set search_path = '' as $$
  select jsonb_build_object(
    'sig', s.sig, 'checked', s.checked, 'failures', s.failures, 'username', s.username, 'owner', s.owner, 'url', s.url,
    'snapshot', case when s.sig = known_sig then null else s.snapshot end,
    'halls', case when s.sig = known_sig then null else s.halls end,
    'person', (select jsonb_build_object('active', p.active, 'settings', p.settings, 'progress', p.progress, 'version', p.version) from private.people p where p.chat = who),
    'history', coalesce((select jsonb_agg(jsonb_build_object('at', h.at, 'title', h.title, 'text', h.body, 'url', h.url) order by h.id desc) from private.history h where h.chat = who), '[]'))
  from private.state s;
$$;

-- Save someone's settings. False if they, or the schedule, changed since they were read
-- (version 0 = new person): the bot reads again and retries, so no change and no alert is lost.
create function public.bot_save(who bigint, settings jsonb, progress jsonb, version bigint, sig text) returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  perform 1 from private.state s where s.sig = bot_save.sig for update;
  if not found then return false; end if;
  if version = 0 then
    insert into private.people (chat, settings, progress) values (who, bot_save.settings, bot_save.progress) on conflict do nothing;
  else
    update private.people p set active = true, settings = bot_save.settings, progress = bot_save.progress, version = p.version + 1
    where p.chat = who and p.version = bot_save.version;
  end if;
  if not found then return false; end if;
  update private.state s set rev = s.rev + 1, owner = coalesce(s.owner, who) where s.id;
  return true;
end $$;

create function public.bot_leave(who bigint, forget boolean) returns void
language plpgsql security definer set search_path = '' as $$
begin
  update private.state set rev = rev + 1 where id;
  delete from private.outbox where chat = who;
  if forget then
    delete from private.people where chat = who;
    delete from private.history where chat = who;
  else  -- they blocked the bot: keep the settings in case they come back
    update private.people set active = false, version = version + 1 where chat = who;
  end if;
end $$;

create function public.bot_count() returns bigint
language sql security definer set search_path = '' as $$
  select count(*) from private.people where active;
$$;

-- Supabase lets everyone call new functions by default. Only the secret key may call these.
do $$
declare f regprocedure;
begin
  for f in select p.oid::regprocedure from pg_catalog.pg_proc p
           where p.pronamespace = 'public'::regnamespace and p.proname like 'bot\_%' loop
    execute format('revoke all on function %s from public, anon, authenticated', f);
    execute format('grant execute on function %s to service_role', f);
  end loop;
end $$;
