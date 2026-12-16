from unittest import mock

import pytest
import rules
from django.core.cache import cache
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.test import APIClient

from spadeapp.processes.models import Executor, Process, ProcessRun
from spadeapp.processes.service import ProcessService
from spadeapp.users.tests.factories import UserFactory
from spadeapp.utils.permissions import SpadePermissionManager, permission_manager_cache

EXAMPLE_EXECUTOR = "spadeapp.examples.executor.ExampleExecutor"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _normal_user():
    user = UserFactory()
    # Explicitly demoted so ACCOUNT_FIRST_USER_ADMIN cannot promote it.
    user.is_superuser = False
    user.is_staff = False
    user.save()
    return user


@pytest.fixture
def user(db):
    return _normal_user()


@pytest.fixture
def process(db):
    executor = Executor.objects.create(name="executor", callable=EXAMPLE_EXECUTOR)
    return Process.objects.create(code="process", executor=executor, system_params={"region": "EU"})


@pytest.fixture
def client_for():
    def make(user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    return make


class TestRun:
    def test_run_without_params(self, client_for, user, process):
        resp = client_for(user).post(f"/api/v1/processes/{process.id}/run", {}, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.content[:300]
        assert resp.json()["status"] == ProcessRun.Statuses.FINISHED

    def test_run_with_object_params(self, client_for, user, process):
        resp = client_for(user).post(f"/api/v1/processes/{process.id}/run", {"params": {"a": 1}}, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.content[:300]

    def test_run_with_invalid_params(self, client_for, user, process):
        resp = client_for(user).post(f"/api/v1/processes/{process.id}/run", {"params": "{nope"}, format="json")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.json()["error_message"] == "Failed to parse user params as JSON"


class TestRunsList:
    def test_non_integer_process_filter(self, client_for, user, process):
        resp = client_for(user).get("/api/v1/processruns?process=abc")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST


class TestLatestRunsCache:
    def _latest(self, client, process):
        resp = client.get(f"/api/v1/processes/latest_runs?ids={process.id}")
        assert resp.status_code == status.HTTP_200_OK, resp.content[:300]
        return resp.json()

    def test_cache_hit_matches_miss(self, client_for, user, process):
        client = client_for(user)
        client.post(f"/api/v1/processes/{process.id}/run", {"params": '{"a": 1}'}, format="json")

        miss = self._latest(client, process)
        hit = self._latest(client, process)

        assert miss[0]["latest_run"]["id"] is not None
        assert miss[0]["latest_run"]["user_params"] == '{"a": 1}'
        assert miss[0]["latest_run"]["system_params"] == {"region": "EU"}
        assert hit == miss

    def test_run_invalidates_other_users_cache(self, client_for, user, process):
        other_client = client_for(_normal_user())
        assert self._latest(other_client, process) == [{"process_id": process.id, "latest_run": None}]

        client_for(user).post(f"/api/v1/processes/{process.id}/run", {"params": "{}"}, format="json")

        latest_run = self._latest(other_client, process)[0]["latest_run"]
        assert latest_run is not None
        assert latest_run["id"] == ProcessRun.objects.get(process=process).id


@rules.predicate
def run_not_hidden(user, run):
    return run is None or run.error_message != "hidden"


class HideMarkedRunsPermissionManager(SpadePermissionManager):
    def __init__(self):
        super().__init__()
        self.add_rule("processes.view_processrun", run_not_hidden)


class TestLatestRunsRunPermission:
    @pytest.fixture(autouse=True)
    def _hide_marked_runs(self, settings):
        settings.SPADE_PERMISSION_MANAGER = f"{__name__}.HideMarkedRunsPermissionManager"
        permission_manager_cache.cache.clear()
        yield
        permission_manager_cache.cache.clear()

    def test_hidden_latest_run_not_returned(self, client_for, user, process):
        ProcessRun.objects.create(process=process, user=user, error_message="hidden")
        client = client_for(user)

        miss = client.get(f"/api/v1/processes/latest_runs?ids={process.id}").json()
        hit = client.get(f"/api/v1/processes/latest_runs?ids={process.id}").json()

        assert miss == [{"process_id": process.id, "latest_run": None}]
        assert hit == miss

    def test_visible_latest_run_returned(self, client_for, user, process):
        run = ProcessRun.objects.create(process=process, user=user, error_message="shown")

        latest = client_for(user).get(f"/api/v1/processes/latest_runs?ids={process.id}").json()

        assert latest[0]["latest_run"]["id"] == run.id


EXAMPLE_HISTORY_PROVIDER = "spadeapp.examples.history_provider.ExampleHistoryProvider"


@pytest.fixture
def small_pages(monkeypatch):
    monkeypatch.setattr(PageNumberPagination, "page_size", 2)


@pytest.fixture
def provider_process(db):
    executor = Executor.objects.create(
        name="provider", callable=EXAMPLE_EXECUTOR, history_provider_callable=EXAMPLE_HISTORY_PROVIDER
    )
    return Process.objects.create(code="provider-process", executor=executor)


class TestProcessRunHistory:
    def _url(self, process, query=""):
        return f"/api/v1/processruns?process={process.id}{query}"

    def test_local_history_is_paginated(self, client_for, user, process, small_pages):
        runs = [ProcessRun.objects.create(process=process, user=user) for _ in range(3)]

        first = client_for(user).get(self._url(process)).json()
        second = client_for(user).get(first["next"]).json()

        assert first["count"] == len(runs)
        assert [run["id"] for run in first["results"]] == [runs[2].id, runs[1].id]
        assert [run["id"] for run in second["results"]] == [runs[0].id]
        assert second["next"] is None

    def test_local_history_applies_query_filters(self, client_for, user, process):
        ProcessRun.objects.create(process=process, user=user, status=ProcessRun.Statuses.FINISHED)
        error_run = ProcessRun.objects.create(process=process, user=user, status=ProcessRun.Statuses.ERROR)

        body = client_for(user).get(self._url(process, "&status=error")).json()

        assert [run["id"] for run in body["results"]] == [error_run.id]

    def test_missing_process_returns_empty_page(self, client_for, user):
        body = client_for(user).get("/api/v1/processruns?process=999999").json()

        assert body == {"count": 0, "next": None, "previous": None, "results": []}

    def test_provider_history_is_paginated(self, client_for, user, provider_process, small_pages):
        body = client_for(user).get(self._url(provider_process)).json()

        assert body["count"] == 2  # noqa: PLR2004 - ExampleHistoryProvider returns two runs
        assert len(body["results"]) == 2  # noqa: PLR2004

    def test_provider_cache_hit_skips_variables(self, client_for, user, provider_process):
        client = client_for(user)

        with mock.patch(
            "spadeapp.processes.service.VariableService.get_variables_for_process_instance", return_value=[]
        ) as get_variables:
            client.get(self._url(provider_process))
            client.get(self._url(provider_process))

        get_variables.assert_called_once()


class TestSelectRepresentativeRun:
    def _run(self, *, dag_id, status, result=None):
        return ProcessRun(output={"dag_id": dag_id}, status=status, result=result)

    def test_no_runs_returns_none(self):
        assert ProcessService._select_representative_run([]) is None

    def test_single_dag_returns_its_run(self):
        run = self._run(dag_id="a", status=ProcessRun.Statuses.FINISHED, result=ProcessRun.Results.SUCCESS)

        assert ProcessService._select_representative_run([run]) is run

    def test_older_failure_on_one_dag_not_masked_by_newer_success_on_another(self):
        older_failure = self._run(dag_id="a", status=ProcessRun.Statuses.ERROR, result=ProcessRun.Results.FAILED)
        newer_success = self._run(dag_id="b", status=ProcessRun.Statuses.FINISHED, result=ProcessRun.Results.SUCCESS)

        result = ProcessService._select_representative_run([newer_success, older_failure])

        assert result is older_failure

    def test_all_dags_succeeding_returns_success(self):
        runs = [
            self._run(dag_id="a", status=ProcessRun.Statuses.FINISHED, result=ProcessRun.Results.SUCCESS),
            self._run(dag_id="b", status=ProcessRun.Statuses.FINISHED, result=ProcessRun.Results.SUCCESS),
        ]

        result = ProcessService._select_representative_run(runs)

        assert result.result == ProcessRun.Results.SUCCESS

    def test_running_dag_takes_priority_over_succeeded_dag(self):
        running = self._run(dag_id="a", status=ProcessRun.Statuses.RUNNING)
        succeeded = self._run(dag_id="b", status=ProcessRun.Statuses.FINISHED, result=ProcessRun.Results.SUCCESS)

        result = ProcessService._select_representative_run([succeeded, running])

        assert result is running

    def test_only_each_dags_latest_run_is_considered(self):
        newest_a_success = self._run(
            dag_id="a", status=ProcessRun.Statuses.FINISHED, result=ProcessRun.Results.SUCCESS
        )
        older_a_failure = self._run(dag_id="a", status=ProcessRun.Statuses.ERROR, result=ProcessRun.Results.FAILED)
        b_running = self._run(dag_id="b", status=ProcessRun.Statuses.RUNNING)

        result = ProcessService._select_representative_run([newest_a_success, b_running, older_a_failure])

        assert result is b_running


class TestLatestRunsProviderCaching:
    def _provider_process(self, code):
        executor, _ = Executor.objects.get_or_create(
            name="provider", callable=EXAMPLE_EXECUTOR, history_provider_callable=EXAMPLE_HISTORY_PROVIDER
        )
        return Process.objects.create(code=code, executor=executor)

    def test_different_id_sets_reuse_provider_cache(self, client_for, user, settings):
        # Sequential so the transactional test data is visible to every lookup.
        settings.SPADE_HISTORY_PROVIDER_MAX_WORKERS = 1
        first = self._provider_process("cache-first")
        second = self._provider_process("cache-second")
        client = client_for(user)

        with mock.patch(
            "spadeapp.processes.service.VariableService.get_variables_for_process_instance", return_value=[]
        ) as get_variables:
            client.get(f"/api/v1/processes/latest_runs?ids={first.id}")
            body = client.get(f"/api/v1/processes/latest_runs?ids={first.id},{second.id}").json()

        # ``first`` is fetched once then reused for the larger id set; ``second`` is fetched once.
        assert get_variables.call_count == 2  # noqa: PLR2004
        assert {item["process_id"] for item in body} == {first.id, second.id}
        assert all(item["latest_run"] is not None for item in body)

    def test_history_cache_key_ignores_selection_and_pagination(self):
        class Request:
            def __init__(self, params):
                self.GET = params
                self.user = type("User", (), {"id": 7})()

        process = type(
            "Process", (), {"id": 11, "executor": type("Executor", (), {"history_provider_callable": "provider"})()}
        )()

        keys = {
            ProcessService._get_history_cache_key(process, Request({"ids": "1,2,3"})),
            ProcessService._get_history_cache_key(process, Request({"process": "11", "page": "2", "ordering": "-id"})),
            ProcessService._get_history_cache_key(process, Request({})),
        }

        assert len(keys) == 1


@pytest.mark.django_db(transaction=True)
def test_latest_runs_fetches_provider_processes_concurrently(client_for, user, settings):
    settings.SPADE_HISTORY_PROVIDER_MAX_WORKERS = 4
    executor = Executor.objects.create(
        name="provider", callable=EXAMPLE_EXECUTOR, history_provider_callable=EXAMPLE_HISTORY_PROVIDER
    )
    processes = [Process.objects.create(code=f"parallel-{index}", executor=executor) for index in range(5)]
    ids = ",".join(str(process.id) for process in processes)

    body = client_for(user).get(f"/api/v1/processes/latest_runs?ids={ids}").json()

    assert {item["process_id"] for item in body} == {process.id for process in processes}
    assert all(item["latest_run"] is not None for item in body)


@pytest.mark.django_db
def test_latest_runs_requests_only_the_latest_run(client_for, user, provider_process, settings):
    settings.SPADE_HISTORY_PROVIDER_MAX_WORKERS = 1

    with mock.patch(
        "spadeapp.examples.history_provider.ExampleHistoryProvider.get_runs", return_value=[]
    ) as provider_get_runs:
        client_for(user).get(f"/api/v1/processes/latest_runs?ids={provider_process.id}")

    assert provider_get_runs.call_args.kwargs.get("latest_only") is True


@pytest.mark.django_db
def test_latest_runs_single_provider_process_keeps_request_connection(client_for, user, provider_process):
    # One provider process takes the sequential path on the request thread; that path must not
    # close the request's DB connection mid-transaction (ATOMIC_REQUESTS).
    with mock.patch("spadeapp.examples.history_provider.ExampleHistoryProvider.get_runs", return_value=[]):
        response = client_for(user).get(f"/api/v1/processes/latest_runs?ids={provider_process.id}")

    assert response.status_code == status.HTTP_200_OK
    assert Process.objects.filter(pk=provider_process.pk).exists()


@pytest.mark.django_db
def test_history_endpoint_requests_full_history(client_for, user, provider_process):
    with mock.patch(
        "spadeapp.examples.history_provider.ExampleHistoryProvider.get_runs", return_value=[]
    ) as provider_get_runs:
        client_for(user).get(f"/api/v1/processruns?process={provider_process.id}")

    assert provider_get_runs.call_args.kwargs.get("latest_only") is not True


def test_history_cache_key_separates_latest_from_full():
    class Request:
        def __init__(self):
            self.GET = {}
            self.user = type("User", (), {"id": 7})()

    process = type(
        "Process", (), {"id": 11, "executor": type("Executor", (), {"history_provider_callable": "provider"})()}
    )()

    latest = ProcessService._get_history_cache_key(process, Request(), latest_only=True)
    full = ProcessService._get_history_cache_key(process, Request())

    assert latest != full
