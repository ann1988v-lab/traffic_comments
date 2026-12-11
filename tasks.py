"""Independent immutable job plans, timers and account-level exclusion."""
import asyncio
from contextlib import asynccontextmanager

from accounts import InputError
from comments import Runner


class AccountPool:
    def __init__(self):
        self.active = set()
        self.changed = asyncio.Event()

    async def acquire(self, accounts, stop):
        while self.active & accounts:
            changed = asyncio.create_task(self.changed.wait())
            cancelled = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait((changed, cancelled), return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (changed, cancelled):
                    task.cancel()
                await asyncio.gather(changed, cancelled, return_exceptions=True)
            if stop.is_set():
                raise asyncio.CancelledError()
        if stop.is_set():
            raise asyncio.CancelledError()
        self.active.update(accounts)

    def release(self, accounts):
        self.active.difference_update(accounts)
        changed, self.changed = self.changed, asyncio.Event()
        changed.set()


class JobRunner(Runner):
    def __init__(self, store, notify, reporter, pool):
        super().__init__(store, notify, reporter)
        self.pool = pool

    async def run(self, job_id):
        accounts = {a['account_id'] for a in self.store.job(job_id)['snapshot']['accounts']}
        acquired = False
        try:
            if self.pool.active & accounts:
                self.store.state(job_id, 'queued', 'Ожидает освобождения аккаунта другой задачей')
                await self.safe_notify(f'Задача {job_id} ожидает освобождения аккаунта')
            await self.pool.acquire(accounts, self.stop)
            acquired = True
            self.store.state(job_id, 'running')
            await super().run(job_id)
        except asyncio.CancelledError:
            self.store.state(job_id, 'stopped', 'Остановлена до начала выполнения')
            await self.finish_report(job_id)
        except Exception as exc:
            from accounts import error_text
            self.store.state(job_id, 'error', error_text(exc))
            await self.finish_report(job_id)
        finally:
            if acquired:
                self.pool.release(accounts)


class JobManager:
    def __init__(self, store, notify, reporter=None):
        self.store, self.notify, self.reporter = store, notify, reporter
        self.runners = {}
        self.pool = AccountPool()

    @property
    def active_jobs(self):
        return {ident: runner for ident, runner in self.runners.items() if runner.busy}

    @property
    def busy(self):
        return bool(self.active_jobs)

    @property
    def timer_job(self):
        return next((r.timer_job for r in self.active_jobs.values() if r.timer_job), None)

    def make_runner(self, job_id):
        if job_id in self.active_jobs:
            raise InputError('Эта задача уже запущена или ожидает таймера')
        async def notify(text):
            await self.notify(f'[{job_id}] {text}')
        runner = JobRunner(self.store, notify, self.reporter, self.pool)
        self.runners[job_id] = runner
        return runner

    def launch(self, job_id):
        if self.store.job(job_id)['state'] not in {'draft', 'stopped', 'error', 'interrupted'}:
            raise InputError('Этот план уже запущен, ожидает таймера или завершён')
        self.make_runner(job_id).launch(job_id)

    def schedule(self, job_id, start_at):
        if self.store.job(job_id)['state'] not in {'draft', 'scheduled'}:
            raise InputError('Для таймера нужен новый план')
        self.make_runner(job_id).schedule(job_id, start_at)

    def cancel(self, job_id):
        self.store.job(job_id)
        runner = self.active_jobs.get(job_id)
        if not runner:
            raise InputError('Эта задача уже не выполняется и не ожидает таймера')
        runner.stop.set()

    def cancel_all(self):
        for runner in self.active_jobs.values():
            runner.stop.set()

    def uses_account(self, account_id):
        return any(account_id in {a['account_id'] for a in self.store.job(ident)['snapshot']['accounts']}
                   for ident in self.active_jobs)

    @asynccontextmanager
    async def preview_accounts(self, accounts):
        accounts = set(accounts)
        if self.pool.active & accounts:
            raise InputError('Один из выбранных аккаунтов сейчас выполняет задачу. '
                             'Для нового плана выберите свободный аккаунт или дождитесь завершения.')
        await self.pool.acquire(accounts, asyncio.Event())
        try:
            yield
        finally:
            self.pool.release(accounts)

    async def shutdown(self):
        await asyncio.gather(*(r.shutdown() for r in self.active_jobs.values()))
