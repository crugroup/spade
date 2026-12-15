import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory

from spadeapp.users.models import User
from spadeapp.users.tests.factories import UserFactory
from spadeapp.users.views import UserViewSet


class TestUserViewSet:
    @pytest.fixture
    def api_rf(self) -> APIRequestFactory:
        return APIRequestFactory()

    def test_get_queryset(self, user: User, api_rf: APIRequestFactory):
        view = UserViewSet()
        request = api_rf.get("/fake-url/")
        request.user = user

        view.request = request

        assert user in view.get_queryset()


@pytest.mark.django_db
class TestUserViewSetIdFilter:
    def test_filters_by_id_in(self, admin_user: User):
        users = UserFactory.create_batch(5)
        wanted = [users[1].id, users[3].id]
        client = APIClient()
        client.force_authenticate(admin_user)

        response = client.get("/api/v1/users", {"id__in": ",".join(map(str, wanted))})

        assert response.status_code == status.HTTP_200_OK
        assert sorted(item["id"] for item in response.json()["results"]) == sorted(wanted)

    def test_results_are_ordered_by_id(self, admin_user: User):
        UserFactory.create_batch(3)
        client = APIClient()
        client.force_authenticate(admin_user)

        ids = [item["id"] for item in client.get("/api/v1/users").json()["results"]]

        assert ids == sorted(ids)
