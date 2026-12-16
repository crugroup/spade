import logging
import typing
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.db.models import OuterRef, Subquery
from spadesdk.executor import Executor
from spadesdk.executor import Process as SDKProcess
from spadesdk.executor import RunResult as SDKRunResult
from spadesdk.history_provider import HistoryProvider
from spadesdk.user import User as SDKUser

from ..utils.imports import import_object
from ..utils.params import parse_user_params
from ..variables.service import VariableService
from .models import Process, ProcessRun

logger = logging.getLogger(__name__)
User = get_user_model()

LATEST_RUNS_VERSION_KEY = "latest-runs-version"

# Params that select/paginate rows here rather than change what a history provider returns.
_HISTORY_CACHE_IGNORED_PARAMS = frozenset({"ids", "process", "page", "page_size", "ordering"})


class ProcessService:
    @staticmethod
    def _get_history_cache_key(process: Process, request, *, latest_only: bool = False) -> str | None:
        if request is None:
            return None

        user_id = getattr(getattr(request, "user", None), "id", "anon")
        # Only params that can change what the provider returns belong in the key.
        # Process selection, pagination and ordering are applied by the caller, so
        # including them here would make every page/filter a separate cache entry
        # (e.g. adding one process would invalidate the history of all the others).
        query_string = ""
        if hasattr(request, "GET"):
            query_string = urlencode(
                sorted((key, value) for key, value in request.GET.items() if key not in _HISTORY_CACHE_IGNORED_PARAMS)
            )
        return ":".join(
            [
                "process-runs",
                str(process.id),
                str(user_id),
                process.executor.history_provider_callable or "local",
                "latest" if latest_only else "full",
                query_string,
            ]
        )

    @staticmethod
    def _bump_latest_runs_cache_version() -> None:
        """Increment the global ``latest_runs`` cache version counter.

        A new run changes the latest run seen by every user who can view the
        process, so this invalidates *all* ``latest_runs`` cache entries for all
        users, regardless of which process-ID combination was cached.
        """
        try:
            cache.incr(LATEST_RUNS_VERSION_KEY)
        except ValueError, NotImplementedError:
            # ValueError: key does not exist yet.
            # NotImplementedError: backend doesn't support atomic incr; fall back.
            current = cache.get(LATEST_RUNS_VERSION_KEY, 0) or 0
            cache.set(LATEST_RUNS_VERSION_KEY, int(current) + 1, timeout=86400 * 7)

    @staticmethod
    def _get_latest_runs_cache_key(process_ids: list[int], request) -> str | None:
        if not process_ids:
            return None

        user_id = getattr(getattr(request, "user", None), "id", "anon")
        version = cache.get(LATEST_RUNS_VERSION_KEY, 0)
        return ":".join(["latest-process-runs", str(user_id), str(version), ",".join(map(str, sorted(process_ids)))])

    @staticmethod
    def get_latest_runs_for_processes(processes: list[Process], request) -> dict[int, ProcessRun]:
        """Get the latest run for each process with a batched local-query path."""

        cache_timeout = getattr(settings, "SPADE_LATEST_RUNS_CACHE_TIMEOUT", 60)
        process_ids = [process.id for process in processes]
        cache_key = ProcessService._get_latest_runs_cache_key(process_ids, request)
        if cache_key and cache_timeout > 0:
            cached_payload = cache.get(cache_key)
            if cached_payload is not None:
                user_ids = {run["user_id"] for run in cached_payload.values() if run.get("user_id")}
                users_by_id = User.objects.in_bulk(user_ids)
                processes_by_id = {process.id: process for process in processes}
                return {
                    int(process_id): ProcessRun(
                        id=run.get("id"),
                        process=processes_by_id[int(process_id)],
                        status=run["status"],
                        result=run["result"],
                        output=run["output"],
                        error_message=run["error_message"],
                        created_at=run["created_at"],
                        system_params=run.get("system_params"),
                        user_params=run.get("user_params"),
                        user=users_by_id.get(run.get("user_id")),
                    )
                    for process_id, run in cached_payload.items()
                }

        latest_runs_by_process_id: dict[int, ProcessRun] = {}
        local_process_ids = [process.id for process in processes if not process.executor.history_provider_callable]

        if local_process_ids:
            latest_run_subquery = ProcessRun.objects.filter(process_id=OuterRef("pk")).order_by("-pk").values("pk")[:1]
            process_latest_run_pairs = (
                Process.objects.filter(pk__in=local_process_ids)
                .annotate(latest_run_id=Subquery(latest_run_subquery))
                .values_list("pk", "latest_run_id")
            )
            latest_run_ids_by_process_id = {
                process_id: latest_run_id
                for process_id, latest_run_id in process_latest_run_pairs
                if latest_run_id is not None
            }
            latest_runs = ProcessRun.objects.filter(pk__in=latest_run_ids_by_process_id.values()).select_related(
                "process",
                "user",
            )
            runs_by_id = {run.id: run for run in latest_runs}
            latest_runs_by_process_id.update(
                {
                    process_id: runs_by_id[latest_run_id]
                    for process_id, latest_run_id in latest_run_ids_by_process_id.items()
                    if latest_run_id in runs_by_id
                }
            )

        provider_processes = [process for process in processes if process.executor.history_provider_callable]
        if provider_processes:
            latest_runs_by_process_id.update(
                ProcessService._get_latest_runs_for_provider_processes(provider_processes, request)
            )

        if cache_key and cache_timeout > 0:
            cache.set(
                cache_key,
                {
                    process_id: {
                        "id": run.id,
                        "status": run.status,
                        "result": run.result,
                        "output": run.output,
                        "error_message": run.error_message,
                        "created_at": run.created_at,
                        "system_params": run.system_params,
                        "user_params": run.user_params,
                        "user_id": getattr(run, "user_id", None),
                    }
                    for process_id, run in latest_runs_by_process_id.items()
                },
                cache_timeout,
            )

        return latest_runs_by_process_id

    @staticmethod
    def _get_latest_runs_for_provider_processes(provider_processes: list[Process], request) -> dict[int, ProcessRun]:
        """Get the latest run for each provider-backed process, fetching concurrently.

        Each provider lookup is a remote API round-trip, so doing them one by one
        makes ``latest_runs`` take as long as the sum of every process's history call.
        """
        max_workers = getattr(settings, "SPADE_HISTORY_PROVIDER_MAX_WORKERS", 8)
        latest_runs: dict[int, ProcessRun] = {}
        if max_workers <= 1 or len(provider_processes) == 1:
            for process in provider_processes:
                latest_run = ProcessService._get_latest_run_for_provider_process(process, request)
                if latest_run is not None:
                    latest_runs[process.id] = latest_run
            return latest_runs

        with ThreadPoolExecutor(max_workers=min(max_workers, len(provider_processes))) as pool:
            futures = {
                pool.submit(ProcessService._get_latest_run_in_worker, process, request): process
                for process in provider_processes
            }
            for future in as_completed(futures):
                process = futures[future]
                try:
                    latest_run = future.result()
                except Exception:
                    logger.exception("Failed to load history for process %s", process.code)
                    continue
                if latest_run is not None:
                    latest_runs[process.id] = latest_run
        return latest_runs

    @staticmethod
    def _get_latest_run_for_provider_process(process: Process, request) -> ProcessRun | None:
        return ProcessService._select_representative_run(
            list(ProcessService.get_runs(process, request, latest_only=True))
        )

    @staticmethod
    def _get_latest_run_in_worker(process: Process, request) -> ProcessRun | None:
        """Run the provider lookup in a pool thread, then release that thread's DB connection.

        Only call this from a worker thread: closing the connection on the request thread
        would break the request's open transaction (``ATOMIC_REQUESTS``).
        """
        try:
            return ProcessService._get_latest_run_for_provider_process(process, request)
        finally:
            # Worker threads get their own DB connection; release it so a burst of
            # requests cannot exhaust the database's connection limit.
            connection.close()

    @staticmethod
    def _select_representative_run(runs: list[ProcessRun]) -> ProcessRun | None:
        if not runs:
            return None

        latest_by_dag: dict[str | None, ProcessRun] = {}
        for run in runs:
            dag_id = (run.output or {}).get("dag_id")
            if dag_id not in latest_by_dag:
                latest_by_dag[dag_id] = run

        if len(latest_by_dag) == 1:
            return next(iter(latest_by_dag.values()))

        return min(latest_by_dag.values(), key=ProcessService._run_priority)

    @staticmethod
    def _run_priority(run: ProcessRun) -> int:
        status = (run.status or "").lower()
        result = (run.result or "").lower() if run.result else ""
        if status in ("failed", "error") or result == "failed":
            return 0
        if status in ("running", "new"):
            return 1
        if result == "warning":
            return 2
        return 3

    @staticmethod
    def run_process(process: Process, user, user_params: str) -> ProcessRun:
        """Run a process using the executor."""

        logger.info(f"Running process {process} with executor {process.executor.callable}")
        executor: Executor
        if (object_key := process.executor.callable) not in settings.SPADE_PROCESS_EXECUTORS:
            executor = import_object(object_key)
            settings.SPADE_PROCESS_EXECUTORS[object_key] = executor
        else:
            executor = settings.SPADE_PROCESS_EXECUTORS[object_key]

        run: ProcessRun = ProcessRun.objects.create(
            process=process,
            user=user,
            status=ProcessRun.Statuses.RUNNING,
            user_params=user_params,
            system_params=process.system_params,
        )

        try:
            parsed_user_params = parse_user_params(user_params)
        except ValueError as e:
            run.result = ProcessRun.Results.FAILED
            run.error_message = str(e)
            run.status = ProcessRun.Statuses.ERROR
            run.save()
            ProcessService._bump_latest_runs_cache_version()
            return run

        try:
            # Get variables for the process and merge with system params
            variables = VariableService.get_variables_for_process_instance(process)
            enhanced_system_params = VariableService.merge_variables(process.system_params or {}, variables)

            logger.info(f"Process {process.code} running with {len(variables)} variables")

            result: SDKRunResult = executor.run(
                SDKProcess(
                    code=process.code,
                    system_params=enhanced_system_params,
                ),
                parsed_user_params,
                user=SDKUser(
                    id=user.id,
                    email=user.email,
                    first_name=user.first_name,
                    last_name=user.last_name,
                ),
            )
            run.result = result.result.value if result.result else None
            run.output = result.output
            run.error_message = result.error_message
            # Normalize SDK status: the SDK uses "failed" but the model uses "error"
            sdk_status = result.status.value
            if sdk_status == "failed":
                run.status = ProcessRun.Statuses.ERROR
            else:
                run.status = sdk_status
            run.save()
            # Invalidate all latest_runs caches so every user sees the new run
            # immediately, regardless of which process-ID combination was cached.
            ProcessService._bump_latest_runs_cache_version()
        except Exception as e:
            logger.exception(f"Error running process {process}")
            run.status = ProcessRun.Statuses.ERROR
            run.result = ProcessRun.Results.FAILED
            run.error_message = str(e)
            run.save()
            ProcessService._bump_latest_runs_cache_version()

        return run

    @staticmethod
    def get_runs(process: Process, request, *args, **kwargs) -> typing.Iterable[ProcessRun]:
        """Get the runs for a process."""

        if not process.executor.history_provider_callable:
            return ProcessRun.objects.filter(process=process).order_by("-pk")

        history_provider: HistoryProvider
        if (object_key := process.executor.history_provider_callable) not in settings.SPADE_HISTORY_PROVIDERS:
            try:
                history_provider = import_object(object_key)
                settings.SPADE_HISTORY_PROVIDERS[object_key] = history_provider
            except ImportError, AttributeError:
                logger.exception(
                    "Failed to import history provider %s for process %s. Falling back to local ProcessRun records.",
                    object_key,
                    process.code,
                )
                return ProcessRun.objects.filter(process=process).order_by("-pk")
        else:
            history_provider = settings.SPADE_HISTORY_PROVIDERS[object_key]

        cache_timeout = getattr(settings, "SPADE_HISTORY_PROVIDER_CACHE_TIMEOUT", 60)
        latest_only = bool(kwargs.get("latest_only", False))
        cache_key = ProcessService._get_history_cache_key(process, request, latest_only=latest_only)
        cached_runs = cache.get(cache_key) if cache_key and cache_timeout > 0 else None

        if cached_runs is None:
            # Only needed to call the provider, so skip the variable queries and decryption on a cache hit.
            variables = VariableService.get_variables_for_process_instance(process)
            enhanced_system_params = VariableService.merge_variables(process.system_params or {}, variables)
            provider_results = history_provider.get_runs(
                SDKProcess(
                    code=process.code,
                    system_params=enhanced_system_params,
                ),
                request,
                *args,
                **kwargs,
            )
            cached_runs = [
                {
                    "status": result.status.value,
                    "result": result.result.value if result.result else None,
                    "output": result.output,
                    "error_message": result.error_message,
                    "created_at": result.created_at,
                    "user_id": result.user_id,
                }
                for result in provider_results
            ]
            if cache_key and cache_timeout > 0:
                cache.set(cache_key, cached_runs, cache_timeout)

        user_ids = {run["user_id"] for run in cached_runs if run.get("user_id")}
        users_by_id = User.objects.in_bulk(user_ids)
        return [
            ProcessRun(
                process=process,
                status=run["status"],
                result=run["result"],
                output=run["output"],
                error_message=run["error_message"],
                created_at=run["created_at"],
                user=users_by_id.get(run.get("user_id")),
            )
            for run in cached_runs
        ]
