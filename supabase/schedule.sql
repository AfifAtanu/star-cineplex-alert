-- Run after the bot is on Vercel. Put your own address in the last line.
create extension if not exists pg_cron;
create extension if not exists pg_net with schema extensions;

-- Wake the bot. The token proves the call comes from this database.
create or replace function private.wake_bot() returns void
language sql security definer set search_path = '' as $$
  select net.http_post(
    url := s.url || '/tick',
    headers := jsonb_build_object('Content-Type', 'application/json', 'X-Tick-Token', s.tick_token),
    body := '{}'::jsonb,
    timeout_milliseconds := 55000)
  from private.state s where s.url <> '';
$$;
revoke all on function private.wake_bot() from public;

select cron.schedule('cineplex-check', '* * * * *', 'select private.wake_bot()');
select cron.schedule('cineplex-tidy', '17 3 * * *', $$delete from cron.job_run_details where end_time < now() - interval '2 days'$$);

update private.state set url = 'https://YOUR-PROJECT.vercel.app';
